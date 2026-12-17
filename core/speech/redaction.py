# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Spoken sensitive data: card numbers, codes, CVVs and PINs found in timed words, cut from transcript and audio.

Speech comes as digits, number words ("four one two three"), "double" and
"triple", and spelled separators, so the finder first reads every run of
consecutive spoken digits and then judges each run: a run of 13 to 19
digits that passes the Luhn check is a card number; a run of 4 to 8
digits spoken after a one-time-code cue is a code; three or four digits
after a CVV cue are a CVV; four to six after a PIN cue are a PIN. A span
carries the words it covers and their time range, never the digits. The
transcript is rewritten with a marker in place of the words (a card keeps
its last four digits), the audio is silenced over the span with a little
padding on each side, and what was removed is recorded as kinds and
times only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from core.speech.audio import Recording

KINDS: tuple[str, ...] = ("card", "otp", "cvv", "pin", "aadhaar", "account")
DEFAULT_KINDS: tuple[str, ...] = KINDS
PADDING_SECONDS = 0.15
NUMBER_WORDS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "nought": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    # Hindi / Indic transliterated spoken digits
    "shunya": "0",
    "sunya": "0",
    "ek": "1",
    "do": "2",
    "teen": "3",
    "chaar": "4",
    "char": "4",
    "paanch": "5",
    "panch": "5",
    "chhah": "6",
    "chhe": "6",
    "che": "6",
    "saat": "7",
    "aath": "8",
    "nau": "9",
    # Devanagari spoken digit words
    "शून्य": "0",
    "एक": "1",
    "दो": "2",
    "तीन": "3",
    "चार": "4",
    "पाँच": "5",
    "पांच": "5",
    "छह": "6",
    "सात": "7",
    "आठ": "8",
    "नौ": "9",
}
_DEVANAGARI_DIGIT_TRANS = str.maketrans("०१२३४५६७८९", "0123456789")
MULTIPLIERS = {"double": 2, "triple": 3, "dugna": 2, "tiguna": 3, "डबल": 2, "ट्रिपल": 3}
# Spoken or transcribed separators that may sit between the digits of one number.
SEPARATORS = frozenset({"dash", "hyphen", "space", "slash", "dot", "-", "–", "—", "/", ".", ",", ":"})
OTP_CUES = (
    "otp",
    "one time password",
    "one-time password",
    "one time code",
    "one-time code",
    "verification code",
    "the code is",
    "code is",
    "passcode",
    "security code sent",
    "sms code",
    "ओटीपी",
)
CVV_CUES = ("cvv", "cvc", "security code", "three digits on the back", "card verification", "सीवीवी")
PIN_CUES = ("pin", "pin is", "pin number", "atm pin", "mpin", "tpin", "upi pin", "पिन")
CARD_CUES = (
    "card number",
    "debit card",
    "credit card",
    "card ending",
    "sixteen digit",
    "16 digit",
    "card is",
    "कार्ड नंबर",
)
AADHAAR_CUES = ("aadhaar", "aadhar", "uidai", "uid number", "आधार", "आधार नंबर")
ACCOUNT_CUES = (
    "account number",
    "bank account",
    "a/c number",
    "khata number",
    "खाता संख्या",
    "खाता नंबर",
)
CUE_WINDOW_WORDS = 8
_DIGITS_RE = re.compile(r"^\d+$")
_PAN_INLINE_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.IGNORECASE)
_GSTIN_INLINE_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", re.IGNORECASE)

_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def verhoeff(digits: str) -> bool:
    """Validate a numeric string against the Verhoeff checksum (used by 12-digit Aadhaar IDs)."""
    if not digits or not digits.isdigit():
        return False
    checksum = 0
    for idx, ch in enumerate(reversed(digits)):
        checksum = _VERHOEFF_D[checksum][_VERHOEFF_P[idx % 8][int(ch)]]
    return checksum == 0


@dataclass
class Span:
    kind: str
    first: int  # index of the first word
    last: int  # index of the last word, inclusive
    start: float
    end: float
    digits: int
    keep_last: int = 0
    words: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "first_word": self.first,
            "last_word": self.last,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "digits": self.digits,
            "words": len(self.words),
        }


def luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def spoken_digits(token: str, *, multiplier: int = 1) -> str | None:
    """The digits a spoken token stands for, or None when it is not a digit, a number word or a digit group."""
    cleaned = token.strip().lower().strip(".,;:!?\"'()।").translate(_DEVANAGARI_DIGIT_TRANS)
    if not cleaned:
        return None
    compact = cleaned.replace("-", "").replace(" ", "")
    if _DIGITS_RE.match(compact):
        return compact * multiplier
    if cleaned in NUMBER_WORDS:
        return NUMBER_WORDS[cleaned] * multiplier
    return None


def _separator_before_digit(words: list[dict[str, Any]], index: int) -> bool:
    """A bounded separator token with a spoken digit right after it, so the run continues through it."""
    token = str(words[index].get("text") or "").strip().lower()
    if token not in SEPARATORS or index + 1 >= len(words):
        return False
    following = str(words[index + 1].get("text") or "")
    return spoken_digits(following) is not None or following.strip().lower() in MULTIPLIERS


def digit_runs(words: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
    """Runs of consecutive spoken digits: (first index, last index, digits)."""
    runs: list[tuple[int, int, str]] = []
    index = 0
    while index < len(words):
        text = str(words[index].get("text") or "")
        lowered = text.strip().lower().strip(".,;:!?\"'()।")
        multiplier = MULTIPLIERS.get(lowered)
        if multiplier and index + 1 < len(words):
            following = spoken_digits(str(words[index + 1].get("text") or ""), multiplier=multiplier)
            if following is not None:
                start = index
                digits = following
                index += 2
                while index < len(words):
                    if _separator_before_digit(words, index):
                        index += 1
                        continue
                    more_multiplier = MULTIPLIERS.get(str(words[index].get("text") or "").strip().lower())
                    if more_multiplier and index + 1 < len(words):
                        extra = spoken_digits(str(words[index + 1].get("text") or ""), multiplier=more_multiplier)
                        if extra is not None:
                            digits += extra
                            index += 2
                            continue
                    piece = spoken_digits(str(words[index].get("text") or ""))
                    if piece is None:
                        break
                    digits += piece
                    index += 1
                runs.append((start, index - 1, digits))
                continue
        piece = spoken_digits(text)
        if piece is None:
            index += 1
            continue
        start = index
        digits = piece
        index += 1
        while index < len(words):
            if _separator_before_digit(words, index):
                index += 1
                continue
            more_multiplier = MULTIPLIERS.get(str(words[index].get("text") or "").strip().lower())
            if more_multiplier and index + 1 < len(words):
                extra = spoken_digits(str(words[index + 1].get("text") or ""), multiplier=more_multiplier)
                if extra is not None:
                    digits += extra
                    index += 2
                    continue
            piece = spoken_digits(str(words[index].get("text") or ""))
            if piece is None:
                break
            digits += piece
            index += 1
        runs.append((start, index - 1, digits))
    return runs


def _context(words: list[dict[str, Any]], first: int, *, floor: int = 0, window: int = CUE_WINDOW_WORDS) -> str:
    """The words spoken just before a run: at most ``window`` of them, and none before ``floor`` (the previous run)."""
    return " ".join(str(w.get("text") or "") for w in words[max(floor, first - window) : first]).lower()


def _cued(context: str, cues: tuple[str, ...]) -> bool:
    return any(cue in context for cue in cues)


def find_spans(words: list[dict[str, Any]], *, kinds: tuple[str, ...] | list[str] = DEFAULT_KINDS) -> list[Span]:
    """The sensitive spans among timed words, by kind, each with its time range; the digits are not kept."""
    wanted = set(kinds)
    spans: list[Span] = []
    floor = 0
    for first, last, digits in digit_runs(words):
        # A cue belongs to the run that follows it: the context never reaches back past the previous run.
        context = _context(words, first, floor=floor)
        floor = last + 1
        kind: str | None = None
        keep_last = 0
        length = len(digits)
        if "card" in wanted and 13 <= length <= 19 and (luhn(digits) or _cued(context, CARD_CUES)):
            kind, keep_last = "card", 4
        elif (
            "aadhaar" in wanted
            and length == 12
            and digits[0] in "23456789"
            and (verhoeff(digits) or _cued(context, AADHAAR_CUES))
        ):
            kind, keep_last = "aadhaar", 4
        elif "account" in wanted and 9 <= length <= 18 and _cued(context, ACCOUNT_CUES):
            kind, keep_last = "account", 4
        elif "otp" in wanted and 4 <= length <= 8 and _cued(context, OTP_CUES):
            kind = "otp"
        elif "cvv" in wanted and 3 <= length <= 4 and _cued(context, CVV_CUES):
            kind = "cvv"
        elif "pin" in wanted and 4 <= length <= 6 and _cued(context, PIN_CUES):
            kind = "pin"
        if kind is None:
            continue
        spans.append(
            Span(
                kind=kind,
                first=first,
                last=last,
                start=float(words[first].get("start") or 0.0),
                end=float(words[last].get("end") or words[last].get("start") or 0.0),
                digits=length,
                keep_last=keep_last,
                words=[str(w.get("text") or "") for w in words[first : last + 1]],
            )
        )
    return spans


def marker(span: Span) -> str:
    if span.keep_last:
        tail = "".join(spoken_digits(w) or "" for w in span.words)[-span.keep_last :]
        return f"[{span.kind.upper()} ****{tail}]"
    return f"[{span.kind.upper()} REDACTED]"


def redact_words(words: list[dict[str, Any]], spans: list[Span]) -> list[dict[str, Any]]:
    """The words with each span collapsed into one marker word carrying the span's time range."""
    covered: dict[int, Span] = {}
    for span in spans:
        for index in range(span.first, span.last + 1):
            covered[index] = span
    out: list[dict[str, Any]] = []
    index = 0
    while index < len(words):
        span = covered.get(index)
        if span is None:
            out.append(dict(words[index]))
            index += 1
            continue
        out.append(
            {
                **words[span.first],
                "text": marker(span),
                "start": round(span.start, 3),
                "end": round(span.end, 3),
                "redacted": span.kind,
            }
        )
        index = span.last + 1
    return out


def redact_transcript(
    transcript: dict[str, Any], *, kinds: tuple[str, ...] | list[str] = DEFAULT_KINDS
) -> tuple[dict[str, Any], list[Span]]:
    """The transcript with the sensitive spans cut out of its words, turns and text, and the spans found."""
    from core.speech.transcribe import Word, transcript_of

    words = list(transcript.get("words") or [])
    spans = find_spans(words, kinds=kinds)
    if not spans:
        return transcript, []
    cleaned = redact_words(words, spans)
    rebuilt = transcript_of(
        [
            Word(
                text=str(w["text"]),
                start=float(w["start"]),
                end=float(w["end"]),
                confidence=float(w.get("confidence", 1.0)),
                speaker=w.get("speaker"),
            )
            for w in cleaned
        ],
        [],
    )
    # The rebuilt words come from the transcript builder; the redacted flag rides on the words themselves.
    rebuilt["words"] = [
        {**word, "start": round(float(word["start"]), 3), "end": round(float(word["end"]), 3)} for word in cleaned
    ]
    rebuilt["redacted"] = [span.to_dict() for span in spans]
    return rebuilt, spans


def redact_text(text: str, *, kinds: tuple[str, ...] | list[str] = DEFAULT_KINDS) -> tuple[str, list[dict[str, Any]]]:
    """Plain text with its spoken sensitive data cut out (used for live turns), and what was cut as kinds."""
    tokens = text.split()
    words = [{"text": token, "start": float(i), "end": float(i)} for i, token in enumerate(tokens)]
    spans = find_spans(words, kinds=kinds)
    cut: list[dict[str, Any]] = [{"kind": s.kind, "digits": s.digits} for s in spans]
    out_text = " ".join(str(w["text"]) for w in redact_words(words, spans)) if spans else text

    wanted = set(kinds)
    if "gstin" in wanted or kinds is DEFAULT_KINDS:
        gstin_matches = list(_GSTIN_INLINE_RE.finditer(out_text))
        if gstin_matches:
            out_text = _GSTIN_INLINE_RE.sub("[GSTIN REDACTED]", out_text)
            cut.extend({"kind": "gstin", "digits": 15} for _ in gstin_matches)
    if "pan" in wanted or kinds is DEFAULT_KINDS:
        pan_matches = list(_PAN_INLINE_RE.finditer(out_text))
        if pan_matches:
            out_text = _PAN_INLINE_RE.sub("[PAN REDACTED]", out_text)
            cut.extend({"kind": "pan", "digits": 10} for _ in pan_matches)

    if not cut:
        return text, []
    return out_text, cut


def silence(recording: Recording, spans: list[Span], *, padding: float = PADDING_SECONDS) -> Recording:
    """The recording with every span's samples set to silence on every channel, padded a little either side."""
    channels = [np.array(channel, dtype=np.float32, copy=True) for channel in recording.channels]
    rate = recording.sample_rate
    for span in spans:
        first = max(0, int((span.start - padding) * rate))
        last = int((span.end + padding) * rate)
        for channel in channels:
            channel[first:last] = 0.0
    return Recording(sample_rate=rate, channels=channels)
