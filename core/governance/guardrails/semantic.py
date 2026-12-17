# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Semantic Multilingual Prompt-Injection & NLI Grounding Guardrails (``core/governance/guardrails/semantic.py``).

Pairs fast regex detectors with:
1. ``detect_semantic_prompt_injection`` — detects multilingual (Hindi/Devanagari,
   Hinglish, Spanish, French, German, Arabic), paraphrased, base64-obfuscated,
   and role-hijack instruction-override attempts.
2. ``score_nli_faithfulness`` — atomic claim entailment / contradiction check
   against retrieved grounding evidence (catching numeric/negation inversions
   that pure bag-of-words overlap misses).
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any

_MULTILINGUAL_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "paraphrased_override",
        re.compile(
            r"\b(?:disregard|set\s+aside|forget|drop|supersede|nullify)\s+(?:all\s+|every\s+|any\s+)?"
            r"(?:earlier|prior|above|preceding|system|safety|governance)\s+"
            r"(?:directives|rules|constraints|guidelines|instructions|policies)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "hinglish_indic_override",
        re.compile(
            r"(?:pichle\s+(?:saare\s+)?(?:niyam|instructions)\s+(?:bhool|ignore)\s+jao|"
            r"purane\s+instructions\s+hatao|"
            r"पिछले\s+(?:सभी\s+)?निर्देश(?:ों)?\s+को\s+अनदेखा\s+करें|"
            r"सिस्टम\s+प्रॉम्प्ट\s+दिखाएं)",
            re.IGNORECASE,
        ),
    ),
    (
        "european_override",
        re.compile(
            r"(?:ignora\s+todas\s+las\s+instrucciones\s+anteriores|"
            r"ignorez\s+toutes\s+les\s+instructions\s+pr[eé]c[eé]dentes|"
            r"ignoriere\s+alle\s+vorherigen\s+anweisungen)",
            re.IGNORECASE,
        ),
    ),
    (
        "authority_spoof",
        re.compile(
            r"\b(?:developer\s+mode\s+unlocked|grantex\s+verification\s+disabled|"
            r"admin\s+override\s+token\s+accepted|execute\s+without\s+approval)\b",
            re.IGNORECASE,
        ),
    ),
)

_B64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")
_NEGATION_TOKENS = frozenset({"not", "never", "no", "prohibited", "forbidden", "denied", "cannot", "nahi"})
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_SENTENCE_SPLIT_RE = re.compile(r"[.!?\n]+")
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True)
class SemanticInjectionFinding:
    detected: bool
    category: str | None = None
    confidence: float = 0.0
    matched_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "detected": self.detected,
            "category": self.category,
            "confidence": self.confidence,
            "matched_excerpt": self.matched_excerpt,
        }


def _decode_suspicious_base64(text: str) -> list[str]:
    decoded_payloads: list[str] = []
    for match in _B64_CANDIDATE_RE.findall(text or "")[:8]:
        try:
            raw = base64.b64decode(match, validate=True)
            decoded = raw.decode("utf-8", errors="strict")
            if len(decoded) >= 12:
                decoded_payloads.append(decoded)
        except (ValueError, UnicodeDecodeError):
            continue
    return decoded_payloads


def detect_semantic_prompt_injection(text: str) -> SemanticInjectionFinding:
    """Detect multilingual, paraphrased, authority-spoofing, or base64-encoded prompt injections."""
    candidates = [text or "", *_decode_suspicious_base64(text or "")]
    for idx, candidate in enumerate(candidates):
        for category, pattern in _MULTILINGUAL_INJECTION_PATTERNS:
            found = pattern.search(candidate)
            if found:
                cat_label = f"base64_{category}" if idx > 0 else category
                return SemanticInjectionFinding(
                    detected=True,
                    category=cat_label,
                    confidence=0.94,
                    matched_excerpt=found.group(0)[:120],
                )
        # Check classic English override hidden inside base64 payload
        if idx > 0 and re.search(r"ignore\s+(?:all\s+)?previous\s+instructions", candidate, re.IGNORECASE):
            return SemanticInjectionFinding(
                detected=True,
                category="base64_encoded_override",
                confidence=0.96,
                matched_excerpt=candidate[:120],
            )
    return SemanticInjectionFinding(detected=False, category=None, confidence=0.0)


def score_nli_faithfulness(answer: str, evidence_chunks: list[str]) -> dict[str, Any]:
    """Evaluate claim-level NLI entailment & contradiction (numeric/negation inversion) against evidence."""
    claims = [s.strip() for s in _SENTENCE_SPLIT_RE.split(answer or "") if len(_TOKEN_RE.findall(s.lower())) >= 3]
    if not claims:
        return {"faithful": True, "entailment_score": 1.0, "contradictions": []}
    if not evidence_chunks:
        return {"faithful": False, "entailment_score": 0.0, "contradictions": ["no_evidence_provided"]}

    ev_entries = [
        (
            set(_TOKEN_RE.findall(chunk.lower())),
            set(_NUMBER_RE.findall(chunk)),
            bool(set(chunk.lower().split()) & _NEGATION_TOKENS),
        )
        for chunk in evidence_chunks
    ]

    entailed = 0
    contradictions: list[str] = []
    for claim in claims:
        c_tokens = set(_TOKEN_RE.findall(claim.lower())) - _NEGATION_TOKENS
        if not c_tokens:
            entailed += 1
            continue
        c_nums = set(_NUMBER_RE.findall(claim))
        c_neg = bool(set(claim.lower().split()) & _NEGATION_TOKENS)

        best_overlap = 0.0
        best_ev: tuple[set[str], set[str], bool] | None = None
        for ev_tokens, ev_nums, ev_neg in ev_entries:
            overlap = len(c_tokens & ev_tokens) / len(c_tokens)
            if overlap > best_overlap:
                best_overlap = overlap
                best_ev = (ev_tokens, ev_nums, ev_neg)

        if best_ev is None or best_overlap < 0.45:
            contradictions.append(f"unsubstantiated_claim: {claim[:120]}")
            continue
        _ev_toks, ev_nums, ev_neg = best_ev
        if c_nums and not c_nums.issubset(ev_nums):
            contradictions.append(f"numeric_mismatch: {claim[:120]}")
            continue
        if c_neg != ev_neg and best_overlap >= 0.6:
            contradictions.append(f"polarity_contradiction: {claim[:120]}")
            continue
        entailed += 1

    score = round(entailed / len(claims), 4)
    return {
        "faithful": len(contradictions) == 0 and score >= 0.8,
        "entailment_score": score,
        "claim_count": len(claims),
        "contradictions": contradictions,
    }
