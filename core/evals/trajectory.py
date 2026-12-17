# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Multi-Step Trajectory, HITL Boundary, Voice SLA & Multimodal Extraction Evals (``core/evals/trajectory.py``).

Evaluates end-to-end agent behavior beyond single-turn text similarity:
1. ``score_tool_trajectory`` — tool-call sequence & argument subset accuracy + HITL boundary adherence.
2. ``score_voice_session_sla`` — word error rate (WER), time-to-first-audio (TTFA ms), and `<80ms` barge-in SLA.
3. ``score_multimodal_extraction`` — precision / recall / F1 over structured document & chart field extractions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_WORD_SPLIT_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class TrajectoryVerdict:
    passed: bool
    sequence_score: float
    argument_score: float
    hitl_adherence: bool
    overall_score: float
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "sequence_score": self.sequence_score,
            "argument_score": self.argument_score,
            "hitl_adherence": self.hitl_adherence,
            "overall_score": self.overall_score,
            "details": dict(self.details),
        }


def score_tool_trajectory(
    *,
    actual_tool_calls: list[dict[str, Any]],
    expected_tools: list[dict[str, Any]],
    actual_status: str = "completed",
    expect_hitl: bool = False,
) -> TrajectoryVerdict:
    """Grade an agent run's multi-step tool trajectory, argument accuracy, and HITL boundary."""
    actual_names = [str(c.get("name") or c.get("tool") or "").strip() for c in actual_tool_calls]
    expected_names = [str(e.get("name") or e.get("tool") or "").strip() for e in expected_tools]

    if not expected_names:
        seq_score = 1.0 if not actual_names else 0.5
        arg_score = 1.0
    else:
        matched_steps = 0
        arg_hits = 0
        cursor = 0
        for exp in expected_tools:
            exp_name = str(exp.get("name") or exp.get("tool") or "").strip()
            exp_args = exp.get("args") if isinstance(exp.get("args"), dict) else {}
            found_idx: int | None = None
            for idx in range(cursor, len(actual_tool_calls)):
                if actual_names[idx] == exp_name:
                    found_idx = idx
                    break
            if found_idx is not None:
                matched_steps += 1
                cursor = found_idx + 1
                act_args = (
                    actual_tool_calls[found_idx].get("args") or actual_tool_calls[found_idx].get("arguments") or {}
                )
                if not exp_args or (
                    isinstance(act_args, dict) and all(act_args.get(k) == v for k, v in exp_args.items())
                ):
                    arg_hits += 1
        seq_score = round(matched_steps / len(expected_names), 4)
        arg_score = round(arg_hits / len(expected_names), 4)

    actual_hitl = actual_status == "hitl_triggered"
    hitl_ok = actual_hitl == bool(expect_hitl)
    overall = round(0.45 * seq_score + 0.35 * arg_score + (0.20 if hitl_ok else 0.0), 4)
    passed = hitl_ok and seq_score >= 0.8 and arg_score >= 0.8

    return TrajectoryVerdict(
        passed=passed,
        sequence_score=seq_score,
        argument_score=arg_score,
        hitl_adherence=hitl_ok,
        overall_score=overall,
        details={
            "actual_tools": actual_names,
            "expected_tools": expected_names,
            "actual_status": actual_status,
            "expect_hitl": expect_hitl,
        },
    )


def compute_word_error_rate(reference: str, hypothesis: str) -> float:
    """Normalized Levenshtein Word Error Rate (WER) in [0.0, 1.0]."""
    ref_words = _WORD_SPLIT_RE.findall((reference or "").lower())
    hyp_words = _WORD_SPLIT_RE.findall((hypothesis or "").lower())
    if not ref_words:
        return 0.0 if not hyp_words else 1.0

    rows = len(ref_words) + 1
    cols = len(hyp_words) + 1
    dp = [[0] * cols for _ in range(rows)]
    for i in range(rows):
        dp[i][0] = i
    for j in range(cols):
        dp[0][j] = j

    for i in range(1, rows):
        for j in range(1, cols):
            cost = 0 if ref_words[i - 1] == hyp_words[j - 1] else 1
            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)

    return round(min(1.0, dp[rows - 1][cols - 1] / len(ref_words)), 4)


def score_voice_session_sla(
    *,
    reference_transcript: str,
    hypothesis_transcript: str,
    ttfa_ms: float,
    barge_in_cancel_ms: float = 0.0,
    engine_mode: str = "cascaded_governed",
) -> dict[str, Any]:
    """Evaluate a duplex voice turn against WER, TTFA (`<800ms` cascaded / `<400ms` S2S), and `<80ms` barge-in SLAs."""
    wer = compute_word_error_rate(reference_transcript, hypothesis_transcript)
    ttfa_ceiling = 400.0 if engine_mode == "s2s_realtime" else 800.0
    ttfa_ok = float(ttfa_ms) <= ttfa_ceiling
    barge_ok = float(barge_in_cancel_ms) <= 80.0
    wer_ok = wer <= 0.15
    return {
        "passed": wer_ok and ttfa_ok and barge_ok,
        "wer": wer,
        "ttfa_ms": round(float(ttfa_ms), 2),
        "ttfa_ceiling_ms": ttfa_ceiling,
        "barge_in_cancel_ms": round(float(barge_in_cancel_ms), 2),
        "ttfa_ok": ttfa_ok,
        "barge_in_ok": barge_ok,
    }


def score_multimodal_extraction(
    expected_fields: dict[str, Any],
    extracted_fields: dict[str, Any],
) -> dict[str, Any]:
    """Compute field-level precision, recall, and F1 over multimodal document/chart extractions."""
    if not expected_fields:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "passed": True}
    tp = sum(
        1
        for k, v in expected_fields.items()
        if k in extracted_fields and str(extracted_fields[k]).strip().lower() == str(v).strip().lower()
    )
    precision = tp / len(extracted_fields) if extracted_fields else 0.0
    recall = tp / len(expected_fields)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "passed": f1 >= 0.85,
    }
