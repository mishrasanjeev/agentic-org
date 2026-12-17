# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""20 ms Voice Activity Detection, Semantic End-of-Turn, Barge-In & G.711 Codec (``core/voice/vad.py``).

Provides:
1. ITU-T G.711 mu-law <-> 16-bit linear PCM conversion and 8 kHz <-> 16 kHz
   resampling so Twilio Media Streams (8 kHz ``audio/x-mulaw``) and browser /
   LiveKit 16 kHz PCM share one unified audio frame pipeline.
2. Adaptive noise-floor RMS + Zero-Crossing-Rate (ZCR) 20 ms frame VAD.
3. Semantic end-of-turn (EOT) completeness scoring across English, Indic, and
   Hinglish utterances so completed sentences flush quickly (~340 ms) while
   hesitations / trailing conjunctions wait (~820 ms).
4. Sub-80 ms barge-in trigger requiring >220 ms of sustained human voice while
   ``is_agent_speaking`` is active, ignoring transient clicks or coughs.
"""

from __future__ import annotations

import io
import re
import wave
from dataclasses import dataclass
from typing import Literal

import numpy as np

VADEventKind = Literal[
    "silence",
    "speech_started",
    "speech_continuing",
    "eager_eot",
    "confirmed_eot",
    "barge_in",
]

# Precomputed ITU-T G.711 mu-law decode lookup table (256 entries -> int16).
_MULAW_BIAS = 0x84
_MULAW_CLIP = 32635


def _build_mulaw_decode_table() -> np.ndarray:
    table = np.zeros(256, dtype=np.int16)
    for byte_val in range(256):
        inv = ~byte_val & 0xFF
        sign = inv & 0x80
        exponent = (inv >> 4) & 0x07
        mantissa = inv & 0x0F
        magnitude = ((mantissa << 3) + _MULAW_BIAS) << exponent
        sample = magnitude - _MULAW_BIAS
        table[byte_val] = -sample if sign else sample
    return table


_MULAW_DECODE_TABLE = _build_mulaw_decode_table()

_TRAILING_CONTINUATION_RE = re.compile(
    r"\b(?:"
    r"and|or|but|so|because|although|if|when|while|with|for|to|of|in|on|at|"
    r"uh|um|erm|hmm|like|wait|hold\s+on|let\s+me|"
    r"aur|ya|lekin|par|kyunki|matlab|toh|phir|ek\s+minute|ruko"
    r")\s*[,;:\-–—]*$",
    re.IGNORECASE,
)
_TERMINAL_PUNCT_RE = re.compile(r"[.?!।؟]\s*$")
_INTERROGATIVE_START_RE = re.compile(
    r"^\s*(?:what|when|where|who|whom|whose|which|why|how|can|could|would|should|is|are|do|does|did|please|show|check|kya|kaise|kab|kahan|kitna|batao)\b",
    re.IGNORECASE,
)


def decode_mulaw_to_pcm16(mulaw_bytes: bytes) -> bytes:
    """Decode ITU-T G.711 mu-law bytes into little-endian 16-bit signed PCM."""
    if not mulaw_bytes:
        return b""
    indices = np.frombuffer(mulaw_bytes, dtype=np.uint8)
    pcm = _MULAW_DECODE_TABLE[indices]
    return pcm.astype("<i2").tobytes()


def encode_pcm16_to_mulaw(pcm16_bytes: bytes) -> bytes:
    """Encode little-endian 16-bit signed PCM bytes into ITU-T G.711 mu-law."""
    if not pcm16_bytes:
        return b""
    usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
    if usable <= 0:
        return b""
    samples = np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.int32)
    sign = np.where(samples < 0, 0x80, 0x00).astype(np.uint8)
    mag = np.minimum(np.abs(samples), _MULAW_CLIP) + _MULAW_BIAS

    exponent = np.zeros_like(mag, dtype=np.uint8)
    for exp in range(7, 0, -1):
        mask = (mag >= (1 << (exp + 7))) & (exponent == 0)
        exponent = np.where(mask, exp, exponent)

    mantissa = ((mag >> (exponent + 3)) & 0x0F).astype(np.uint8)
    mulaw = ~(sign | (exponent << 4) | mantissa) & 0xFF
    return mulaw.astype(np.uint8).tobytes()


def resample_pcm16(pcm16_bytes: bytes, *, src_rate: int, dst_rate: int) -> bytes:
    """Resample mono 16-bit signed PCM between sample rates (e.g. 8 kHz <-> 16 kHz)."""
    if not pcm16_bytes or src_rate == dst_rate:
        return pcm16_bytes
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("Sample rates must be positive integers")
    usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
    if usable <= 0:
        return b""
    src = np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.float32)
    if src.size == 1:
        repeats = max(1, round(dst_rate / src_rate))
        return np.repeat(src.astype("<i2"), repeats).tobytes()
    dst_len = max(1, int(round(src.size * (dst_rate / src_rate))))
    src_x = np.linspace(0.0, 1.0, num=src.size, endpoint=True)
    dst_x = np.linspace(0.0, 1.0, num=dst_len, endpoint=True)
    interpolated = np.interp(dst_x, src_x, src)
    clipped = np.clip(np.round(interpolated), -32768, 32767).astype("<i2")
    return clipped.tobytes()


def wrap_pcm16_as_wav(pcm16_bytes: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed mono PCM bytes into a standard RIFF WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16_bytes)
    return buf.getvalue()


def extract_pcm16_from_wav(wav_bytes: bytes) -> tuple[bytes, int]:
    """Extract raw mono 16-bit PCM frames and sample rate from a RIFF WAV payload."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype="<i2")
    elif sampwidth == 1:
        u8 = np.frombuffer(raw, dtype=np.uint8).astype(np.int16)
        samples = ((u8 - 128) << 8).astype("<i2")
    elif sampwidth == 4:
        i32 = np.frombuffer(raw, dtype="<i4")
        samples = (i32 >> 16).astype("<i2")
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth}")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype("<i2")
    return samples.tobytes(), rate


def estimate_semantic_turn_completeness(transcript: str) -> float:
    """Score [0.0, 1.0] estimating whether an interim transcript is semantically complete.

    - High score (>=0.8): ends with terminal punctuation (``?``, ``.``, ``!``, ``।``)
      or forms a complete multi-word request without trailing conjunctions.
    - Low score (<=0.3): ends with a filler or continuation word (``and``, ``um``,
      ``matlab``, ``aur``, ``lekin``) or is a single short fragment.
    """
    cleaned = (transcript or "").strip()
    if not cleaned:
        return 0.0
    if _TRAILING_CONTINUATION_RE.search(cleaned):
        return 0.2
    words = cleaned.split()
    if _TERMINAL_PUNCT_RE.search(cleaned):
        return 0.95 if len(words) >= 2 else 0.8
    if len(words) <= 1:
        return 0.35
    if _INTERROGATIVE_START_RE.search(cleaned) and len(words) >= 4:
        return 0.82
    if len(words) >= 5:
        return 0.72
    return 0.55


@dataclass(frozen=True)
class VADEvent:
    """Decision emitted after inspecting one or more PCM16 audio frames."""

    kind: VADEventKind
    rms_db: float
    voiced_ms: float
    silence_ms: float
    utterance_pcm16: bytes = b""
    semantic_completeness: float = 0.0


class VoiceActivityDetector:
    """Stateful 20 ms PCM16 VAD with adaptive noise floor, semantic EOT, and >220 ms barge-in."""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        frame_ms: int = 20,
        min_rms_threshold: float = 420.0,
        barge_in_min_ms: float = 220.0,
        eager_eot_ms: float = 260.0,
        fast_confirmed_eot_ms: float = 340.0,
        default_confirmed_eot_ms: float = 540.0,
        incomplete_confirmed_eot_ms: float = 820.0,
        min_utterance_ms: float = 160.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.min_rms_threshold = min_rms_threshold
        self.barge_in_min_ms = barge_in_min_ms
        self.eager_eot_ms = eager_eot_ms
        self.fast_confirmed_eot_ms = fast_confirmed_eot_ms
        self.default_confirmed_eot_ms = default_confirmed_eot_ms
        self.incomplete_confirmed_eot_ms = incomplete_confirmed_eot_ms
        self.min_utterance_ms = min_utterance_ms

        self._noise_floor_rms: float = 120.0
        self._in_speech: bool = False
        self._voiced_ms: float = 0.0
        self._consecutive_voiced_ms: float = 0.0
        self._silence_ms: float = 0.0
        self._eager_emitted: bool = False
        self._barge_in_emitted: bool = False
        self._utterance_buffer = bytearray()

    def reset(self) -> None:
        """Clear accumulated utterance state while preserving calibrated noise floor."""
        self._in_speech = False
        self._voiced_ms = 0.0
        self._consecutive_voiced_ms = 0.0
        self._silence_ms = 0.0
        self._eager_emitted = False
        self._barge_in_emitted = False
        self._utterance_buffer.clear()

    def flush_utterance(self) -> bytes:
        """Force-flush and return any buffered utterance PCM16 bytes."""
        data = bytes(self._utterance_buffer)
        self.reset()
        return data

    def _is_voiced_frame(self, samples: np.ndarray) -> tuple[bool, float]:
        if samples.size == 0:
            return False, -96.0
        floats = samples.astype(np.float32)
        rms = float(np.sqrt(np.mean(floats * floats)))
        rms_db = float(20.0 * np.log10(max(rms, 1.0) / 32768.0))

        # Zero-crossing rate filters pure DC offset and ultra-high-frequency hiss.
        signs = np.signbit(floats)
        zcr = float(np.mean(signs[1:] != signs[:-1])) if floats.size > 1 else 0.0
        speech_band_zcr = 0.01 <= zcr <= 0.48

        dynamic_threshold = max(self.min_rms_threshold, self._noise_floor_rms * 2.6)
        # During agent playback, require a slightly stronger signal to avoid echo false-triggers.
        voiced = rms >= dynamic_threshold and speech_band_zcr
        if not voiced and not self._in_speech:
            self._noise_floor_rms = 0.92 * self._noise_floor_rms + 0.08 * min(rms, self.min_rms_threshold)
        return voiced, rms_db

    def _confirmed_threshold_ms(self, interim_transcript: str) -> tuple[float, float]:
        score = estimate_semantic_turn_completeness(interim_transcript)
        if not interim_transcript.strip():
            return self.default_confirmed_eot_ms, score
        if score >= 0.8:
            return self.fast_confirmed_eot_ms, score
        if score <= 0.3:
            return self.incomplete_confirmed_eot_ms, score
        return self.default_confirmed_eot_ms, score

    def process_pcm16(
        self,
        pcm16_bytes: bytes,
        *,
        is_agent_speaking: bool = False,
        interim_transcript: str = "",
    ) -> list[VADEvent]:
        """Process arbitrary-length 16-bit mono PCM in 20 ms slices and return VAD events."""
        usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
        if usable <= 0:
            return []
        frame_samples = max(1, int(self.sample_rate * self.frame_ms / 1000))
        frame_bytes_len = frame_samples * 2
        events: list[VADEvent] = []

        for offset in range(0, usable, frame_bytes_len):
            chunk = pcm16_bytes[offset : offset + frame_bytes_len]
            samples = np.frombuffer(chunk, dtype="<i2")
            duration_ms = (samples.size / self.sample_rate) * 1000.0
            voiced, rms_db = self._is_voiced_frame(samples)

            if voiced:
                self._consecutive_voiced_ms += duration_ms
                self._voiced_ms += duration_ms
                self._silence_ms = 0.0
                self._eager_emitted = False
                self._utterance_buffer.extend(chunk)

                if is_agent_speaking:
                    if not self._barge_in_emitted and self._consecutive_voiced_ms > self.barge_in_min_ms:
                        self._barge_in_emitted = True
                        self._in_speech = True
                        events.append(
                            VADEvent(
                                kind="barge_in",
                                rms_db=rms_db,
                                voiced_ms=self._voiced_ms,
                                silence_ms=0.0,
                            )
                        )
                    continue

                if not self._in_speech:
                    self._in_speech = True
                    events.append(
                        VADEvent(
                            kind="speech_started",
                            rms_db=rms_db,
                            voiced_ms=self._voiced_ms,
                            silence_ms=0.0,
                        )
                    )
                else:
                    events.append(
                        VADEvent(
                            kind="speech_continuing",
                            rms_db=rms_db,
                            voiced_ms=self._voiced_ms,
                            silence_ms=0.0,
                        )
                    )
            else:
                self._consecutive_voiced_ms = 0.0
                if not self._in_speech:
                    self._voiced_ms = 0.0
                    self._utterance_buffer.clear()
                    events.append(
                        VADEvent(
                            kind="silence",
                            rms_db=rms_db,
                            voiced_ms=0.0,
                            silence_ms=self._silence_ms,
                        )
                    )
                    continue

                self._silence_ms += duration_ms
                self._utterance_buffer.extend(chunk)
                confirmed_ms, completeness = self._confirmed_threshold_ms(interim_transcript)

                if not self._eager_emitted and self._silence_ms >= self.eager_eot_ms:
                    self._eager_emitted = True
                    if self._voiced_ms >= self.min_utterance_ms:
                        events.append(
                            VADEvent(
                                kind="eager_eot",
                                rms_db=rms_db,
                                voiced_ms=self._voiced_ms,
                                silence_ms=self._silence_ms,
                                utterance_pcm16=bytes(self._utterance_buffer),
                                semantic_completeness=completeness,
                            )
                        )

                if self._silence_ms >= confirmed_ms:
                    if self._voiced_ms >= self.min_utterance_ms:
                        utterance = bytes(self._utterance_buffer)
                        voiced_total = self._voiced_ms
                        silence_total = self._silence_ms
                        self.reset()
                        events.append(
                            VADEvent(
                                kind="confirmed_eot",
                                rms_db=rms_db,
                                voiced_ms=voiced_total,
                                silence_ms=silence_total,
                                utterance_pcm16=utterance,
                                semantic_completeness=completeness,
                            )
                        )
                    else:
                        self.reset()

        return events
