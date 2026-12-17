# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Pluggable async Speech-to-Text (STT) adapters with 16 kHz normalization & keyterm boosting.

Supported engines:
- ``sarvam`` (``stt_sarvam`` — Sarvam Saaras v2 for 11+ Indic languages, Hinglish, and auto-detect)
- ``deepgram`` (``stt_deepgram`` — Deepgram Nova-3 with keyterm vocabulary boosting and language detection)
- ``azure`` (``stt_azure`` — Azure Cognitive Services Speech-to-Text)
- ``google`` (``stt_google`` — Google Cloud Speech-to-Text v1 with speechContexts phrase hints)
- ``whisper_local`` (local ``faster-whisper`` running on a worker thread via ``asyncio.to_thread``)

Every cloud provider resolves its credential strictly through ``core.ai_providers.resolver``
(enforcing tenant BYO tokens, residency attestations, and fallback policies) and executes over
DNS-pinned public HTTPS via ``build_pinned_async_transport``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from core.ai_providers.resolver import ProviderNotConfigured, ResolvedCredential, get_provider_credential
from core.media.sniff import UnsupportedMediaError, sniff_media
from core.media.transcode import normalize_audio_to_wav16k
from core.security.egress import build_pinned_async_transport, validate_public_url_async
from core.voice.locales import build_stt_keyterms, is_indic_locale, normalize_voice_locale

logger = structlog.get_logger()

_AZURE_REGION_RE = re.compile(r"^[a-z0-9-]{2,32}$")
_STT_TIMEOUT_S = 45.0

STT_ENGINE_SLUGS: dict[str, str] = {
    "sarvam": "stt_sarvam",
    "stt_sarvam": "stt_sarvam",
    "deepgram": "stt_deepgram",
    "stt_deepgram": "stt_deepgram",
    "azure": "stt_azure",
    "stt_azure": "stt_azure",
    "google": "stt_google",
    "stt_google": "stt_google",
    "whisper_local": "whisper_local",
    "faster_whisper": "whisper_local",
}


class VoiceSTTError(RuntimeError):
    """Typed STT error with an HTTP-compatible status code and safe error code."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class STTWord:
    text: str
    start_ms: int
    end_ms: int
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "confidence": round(self.confidence, 3),
        }


@dataclass(frozen=True, slots=True)
class STTResult:
    text: str
    language: str
    engine: str
    confidence: float
    duration_ms: int
    words: list[STTWord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "language": self.language,
            "engine": self.engine,
            "confidence": round(self.confidence, 3),
            "duration_ms": self.duration_ms,
            "words": [w.to_dict() for w in self.words],
        }


def whisper_local_available() -> bool:
    try:
        import faster_whisper  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return False
    return True


async def prepare_wav16k_audio(
    audio_bytes: bytes,
    *,
    filename: str = "audio.wav",
    declared_mime_type: str | None = None,
) -> tuple[bytes, int, str]:
    """Sniff magic bytes and normalize WebM/Opus/MP3/M4A/Ogg/WAV audio to 16 kHz mono PCM WAV."""
    if not audio_bytes:
        raise VoiceSTTError(400, "empty_audio", "Audio payload is empty")
    try:
        sniffed = sniff_media(audio_bytes, filename=filename, declared_mime=declared_mime_type)
    except UnsupportedMediaError as exc:
        raise VoiceSTTError(415, "unsupported_audio_format", str(exc)) from exc

    if sniffed.modality not in {"audio", "video"}:
        raise VoiceSTTError(
            415,
            "not_audio_payload",
            f"Expected audio payload, detected {sniffed.mime_type} ({sniffed.modality})",
        )

    try:
        wav_bytes, meta = await normalize_audio_to_wav16k(audio_bytes, sniffed.mime_type)
    except ValueError as exc:
        raise VoiceSTTError(422, "audio_transcode_failed", str(exc)) from exc
    duration_ms = int(meta.get("duration_ms") or 0)
    return wav_bytes, duration_ms, sniffed.mime_type


async def _transcribe_sarvam(
    cred: ResolvedCredential,
    wav_bytes: bytes,
    *,
    language: str,
    duration_ms: int,
) -> STTResult:
    spec = normalize_voice_locale(language)
    lang_code = spec.sarvam_code or "unknown"
    data_fields: dict[str, str] = {
        "model": "saaras:v2",
        "language_code": lang_code,
    }
    try:
        async with httpx.AsyncClient(
            timeout=_STT_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.sarvam.ai/speech-to-text",
                headers={"api-subscription-key": cred.secret},
                data=data_fields,
                files={"file": ("speech.wav", wav_bytes, "audio/wav")},
            )
    except httpx.HTTPError as exc:
        raise VoiceSTTError(502, "stt_provider_unreachable", f"Sarvam STT failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceSTTError(502, "stt_provider_error", f"Sarvam STT returned HTTP {resp.status_code}")

    payload = resp.json() if resp.content else {}
    transcript = str(payload.get("transcript") or "").strip()
    detected_lang = str(payload.get("language_code") or (spec.code if spec.code != "auto_detect" else "en-IN"))
    return STTResult(
        text=transcript,
        language=detected_lang,
        engine="sarvam",
        confidence=0.95 if transcript else 0.0,
        duration_ms=duration_ms,
        words=[],
    )


async def _transcribe_deepgram(
    cred: ResolvedCredential,
    wav_bytes: bytes,
    *,
    language: str,
    keyterms: list[str],
    duration_ms: int,
) -> STTResult:
    spec = normalize_voice_locale(language)
    query_items: list[tuple[str, str]] = [
        ("model", "nova-3"),
        ("punctuate", "true"),
        ("smart_format", "true"),
    ]
    if spec.code == "auto_detect":
        query_items.append(("detect_language", "true"))
    else:
        query_items.append(("language", spec.deepgram_code))
    for term in keyterms[:25]:
        query_items.append(("keyterm", term))

    try:
        async with httpx.AsyncClient(
            timeout=_STT_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.deepgram.com/v1/listen",
                params=query_items,
                headers={
                    "Authorization": f"Token {cred.secret}",
                    "Content-Type": "audio/wav",
                },
                content=wav_bytes,
            )
    except httpx.HTTPError as exc:
        raise VoiceSTTError(502, "stt_provider_unreachable", f"Deepgram STT failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceSTTError(502, "stt_provider_error", f"Deepgram STT returned HTTP {resp.status_code}")

    payload = resp.json() if resp.content else {}
    channels = (payload.get("results") or {}).get("channels") or []
    alt = ((channels[0].get("alternatives") or [{}])[0]) if channels else {}
    transcript = str(alt.get("transcript") or "").strip()
    confidence = float(alt.get("confidence") or (0.95 if transcript else 0.0))
    detected_lang = str(
        (channels[0].get("detected_language") if channels else None)
        or (spec.code if spec.code != "auto_detect" else "en-IN")
    )
    words: list[STTWord] = []
    for w in alt.get("words") or []:
        word_text = str(w.get("punctuated_word") or w.get("word") or "").strip()
        if word_text:
            words.append(
                STTWord(
                    text=word_text,
                    start_ms=int(round(float(w.get("start") or 0.0) * 1000)),
                    end_ms=int(round(float(w.get("end") or 0.0) * 1000)),
                    confidence=float(w.get("confidence") or confidence),
                )
            )
    return STTResult(
        text=transcript,
        language=detected_lang,
        engine="deepgram",
        confidence=confidence,
        duration_ms=duration_ms,
        words=words,
    )


async def _transcribe_azure(
    cred: ResolvedCredential,
    wav_bytes: bytes,
    *,
    language: str,
    duration_ms: int,
) -> STTResult:
    cfg = cred.provider_config if isinstance(cred.provider_config, dict) else {}
    region = str(cfg.get("region") or "centralindia").strip().lower()
    if not _AZURE_REGION_RE.match(region):
        raise VoiceSTTError(422, "invalid_azure_region", "Azure Speech provider_config.region is malformed")
    spec = normalize_voice_locale(language)
    azure_lang = "en-IN" if spec.code in {"auto_detect", "hi-Latn"} else spec.code
    validated = await validate_public_url_async(
        f"https://{region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1",
        allowed_schemes=("https",),
        require_dns=True,
    )
    try:
        async with httpx.AsyncClient(
            timeout=_STT_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                validated.url,
                params={"language": azure_lang, "format": "detailed"},
                headers={
                    "Ocp-Apim-Subscription-Key": cred.secret,
                    "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
                },
                content=wav_bytes,
            )
    except httpx.HTTPError as exc:
        raise VoiceSTTError(502, "stt_provider_unreachable", f"Azure STT failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceSTTError(502, "stt_provider_error", f"Azure STT returned HTTP {resp.status_code}")

    payload = resp.json() if resp.content else {}
    nbest = payload.get("NBest") or []
    best = nbest[0] if nbest and isinstance(nbest[0], dict) else {}
    transcript = str(best.get("Display") or payload.get("DisplayText") or "").strip()
    confidence = float(best.get("Confidence") or (0.92 if transcript else 0.0))
    return STTResult(
        text=transcript,
        language=azure_lang,
        engine="azure",
        confidence=confidence,
        duration_ms=duration_ms,
    )


async def _transcribe_google(
    cred: ResolvedCredential,
    wav_bytes: bytes,
    *,
    language: str,
    keyterms: list[str],
    duration_ms: int,
) -> STTResult:
    spec = normalize_voice_locale(language)
    primary_lang = "hi-IN" if spec.code == "hi-Latn" else ("en-IN" if spec.code == "auto_detect" else spec.code)
    config: dict[str, Any] = {
        "encoding": "LINEAR16",
        "sampleRateHertz": 16000,
        "languageCode": primary_lang,
        "enableAutomaticPunctuation": True,
    }
    if spec.code in {"auto_detect", "hi-Latn"}:
        config["alternativeLanguageCodes"] = ["hi-IN", "en-US"]
    if keyterms:
        config["speechContexts"] = [{"phrases": keyterms[:30], "boost": 12.0}]

    # Strip the 44-byte RIFF/WAV header so Google LINEAR16 receives raw PCM16 samples.
    pcm_payload = wav_bytes[44:] if len(wav_bytes) > 44 and wav_bytes[:4] == b"RIFF" else wav_bytes
    body = {
        "config": config,
        "audio": {"content": base64.b64encode(pcm_payload).decode("ascii")},
    }
    try:
        async with httpx.AsyncClient(
            timeout=_STT_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://speech.googleapis.com/v1/speech:recognize",
                headers={"X-Goog-Api-Key": cred.secret, "Content-Type": "application/json"},
                json=body,
            )
    except httpx.HTTPError as exc:
        raise VoiceSTTError(502, "stt_provider_unreachable", f"Google STT failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceSTTError(502, "stt_provider_error", f"Google STT returned HTTP {resp.status_code}")

    payload = resp.json() if resp.content else {}
    results = payload.get("results") or []
    parts: list[str] = []
    confidences: list[float] = []
    for item in results:
        alts = item.get("alternatives") or []
        if alts and isinstance(alts[0], dict):
            seg_text = str(alts[0].get("transcript") or "").strip()
            if seg_text:
                parts.append(seg_text)
                confidences.append(float(alts[0].get("confidence") or 0.9))
    transcript = " ".join(parts).strip()
    avg_conf = sum(confidences) / len(confidences) if confidences else 0.0
    return STTResult(
        text=transcript,
        language=primary_lang,
        engine="google",
        confidence=avg_conf,
        duration_ms=duration_ms,
    )


def _transcribe_whisper_sync(
    wav_bytes: bytes,
    *,
    language: str,
    keyterms: list[str],
    duration_ms: int,
) -> STTResult:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    spec = normalize_voice_locale(language)
    whisper_lang = None if spec.code in {"auto_detect", "hi-Latn"} else spec.code.split("-", 1)[0]
    prompt = ", ".join(keyterms[:25]) if keyterms else None
    model = WhisperModel("base", device="cpu", compute_type="int8")
    segments, info = model.transcribe(
        io.BytesIO(wav_bytes),
        language=whisper_lang,
        initial_prompt=prompt,
        word_timestamps=True,
        vad_filter=True,
    )
    words: list[STTWord] = []
    text_parts: list[str] = []
    for seg in segments:
        seg_txt = str(getattr(seg, "text", "") or "").strip()
        if seg_txt:
            text_parts.append(seg_txt)
        for word in getattr(seg, "words", None) or []:
            w_txt = str(getattr(word, "word", "") or "").strip()
            if w_txt:
                words.append(
                    STTWord(
                        text=w_txt,
                        start_ms=int(round(float(getattr(word, "start", 0.0)) * 1000)),
                        end_ms=int(round(float(getattr(word, "end", 0.0)) * 1000)),
                        confidence=float(getattr(word, "probability", 0.9)),
                    )
                )
    transcript = " ".join(text_parts).strip()
    detected = str(getattr(info, "language", "") or whisper_lang or "en-IN")
    avg_conf = sum(w.confidence for w in words) / len(words) if words else (0.9 if transcript else 0.0)
    return STTResult(
        text=transcript,
        language=detected,
        engine="whisper_local",
        confidence=avg_conf,
        duration_ms=duration_ms,
        words=words,
    )


async def resolve_stt_engine_and_credential(
    tenant_id: uuid.UUID,
    *,
    requested_engine: str = "auto",
    language: str = "en-IN",
) -> tuple[str, ResolvedCredential | None]:
    """Select an active STT engine and resolve its tenant/platform credential."""
    engine = (requested_engine or "auto").strip().lower()
    if engine and engine not in {"auto", "provider_managed"}:
        slug = STT_ENGINE_SLUGS.get(engine)
        if slug is None:
            raise VoiceSTTError(422, "unknown_stt_engine", f"Unsupported STT engine: {engine!r}")
        if slug == "whisper_local":
            if not whisper_local_available():
                raise VoiceSTTError(
                    503,
                    "whisper_local_unavailable",
                    "faster-whisper is not installed in this runtime; configure a cloud STT credential",
                )
            return "whisper_local", None
        try:
            cred = await get_provider_credential(tenant_id, slug, "stt")
        except ProviderNotConfigured as exc:
            raise VoiceSTTError(
                503,
                "stt_credential_missing",
                f"No credential configured for {slug}. Add one in AI Provider Credentials.",
            ) from exc
        canonical = slug.removeprefix("stt_")
        return canonical, cred

    # Auto-selection: prefer Sarvam first for Indic/Hinglish locales, else Deepgram -> Sarvam -> Azure -> Google.
    candidates = (
        ("stt_sarvam", "stt_deepgram", "stt_azure", "stt_google")
        if is_indic_locale(language) or language == "auto_detect"
        else ("stt_deepgram", "stt_sarvam", "stt_azure", "stt_google")
    )
    for slug in candidates:
        try:
            cred = await get_provider_credential(tenant_id, slug, "stt")
            return slug.removeprefix("stt_"), cred
        except ProviderNotConfigured:
            continue

    if whisper_local_available():
        return "whisper_local", None

    raise VoiceSTTError(
        503,
        "no_stt_engine_configured",
        "No STT provider credential is configured for this tenant (Sarvam, Deepgram, Azure, or Google).",
    )


async def transcribe_audio(
    tenant_id: uuid.UUID,
    audio_bytes: bytes,
    *,
    filename: str = "audio.wav",
    declared_mime_type: str | None = None,
    language: str = "en-IN",
    engine: str = "auto",
    keyterms: list[str] | None = None,
) -> STTResult:
    """Normalize arbitrary audio to 16 kHz mono WAV and transcribe via the resolved STT engine."""
    wav_bytes, duration_ms, _orig_mime = await prepare_wav16k_audio(
        audio_bytes,
        filename=filename,
        declared_mime_type=declared_mime_type,
    )
    merged_keyterms = build_stt_keyterms(keyterms)
    canonical_engine, cred = await resolve_stt_engine_and_credential(
        tenant_id,
        requested_engine=engine,
        language=language,
    )
    if canonical_engine == "whisper_local":
        return await asyncio.to_thread(
            _transcribe_whisper_sync,
            wav_bytes,
            language=language,
            keyterms=merged_keyterms,
            duration_ms=duration_ms,
        )
    assert cred is not None
    if canonical_engine == "sarvam":
        return await _transcribe_sarvam(cred, wav_bytes, language=language, duration_ms=duration_ms)
    if canonical_engine == "deepgram":
        return await _transcribe_deepgram(
            cred,
            wav_bytes,
            language=language,
            keyterms=merged_keyterms,
            duration_ms=duration_ms,
        )
    if canonical_engine == "azure":
        return await _transcribe_azure(cred, wav_bytes, language=language, duration_ms=duration_ms)
    if canonical_engine == "google":
        return await _transcribe_google(
            cred,
            wav_bytes,
            language=language,
            keyterms=merged_keyterms,
            duration_ms=duration_ms,
        )
    raise VoiceSTTError(422, "unknown_stt_engine", f"Unsupported STT engine: {canonical_engine!r}")
